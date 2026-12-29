"""Test which capture method can see WDA-protected windows WITHOUT removing WDA.
Run as admin on the VPS where Parakeet AI is running."""
import ctypes
from ctypes import wintypes
import struct, time, sys

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)
dwm = ctypes.WinDLL("dwmapi", use_last_error=True)

# ---------------------------------------------------------------------------
# Step 1: find a WDA-protected window
# ---------------------------------------------------------------------------
u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumWindows.restype = wintypes.BOOL
u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.IsWindowVisible.restype = wintypes.BOOL
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.restype = ctypes.c_int
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowRect.restype = wintypes.BOOL

target_hwnd = None
target_title = ""

@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def find_wda(hwnd, _lp):
    global target_hwnd, target_title
    if not u32.IsWindowVisible(hwnd):
        return True
    val = wintypes.DWORD()
    if not u32.GetWindowDisplayAffinity(hwnd, ctypes.byref(val)):
        return True
    if val.value not in (0x01, 0x11):
        return True
    buf = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, buf, 256)
    target_hwnd = int(hwnd)
    target_title = buf.value
    return False  # stop

u32.EnumWindows(find_wda, 0)
if not target_hwnd:
    print("No WDA-protected window found. Run Parakeet AI first.")
    sys.exit(1)

r = wintypes.RECT()
u32.GetWindowRect(target_hwnd, ctypes.byref(r))
x, y, w, h = r.left, r.top, r.right - r.left, r.bottom - r.top
print("Found WDA window: hwnd=%d  title='%s'  rect=(%d,%d,%d,%d)" % (
    target_hwnd, target_title, x, y, w, h))

# helper: check how many non-black pixels in BGRA buffer
def check_pixels(buf, w, h, label):
    total = w * h
    nz = 0
    for i in range(0, len(buf), 4):
        if buf[i] or buf[i+1] or buf[i+2]:
            nz += 1
    pct = 100.0 * nz / total if total else 0
    verdict = "HAS CONTENT" if pct > 5 else "BLACK (no content)"
    print("  [%s] %d/%d non-black pixels (%.1f%%) — %s" % (label, nz, total, pct, verdict))
    return pct > 5

# ---------------------------------------------------------------------------
# Test 1: BitBlt from screen DC (standard GDI) — should be BLACK (baseline)
# ---------------------------------------------------------------------------
print("\n--- Test 1: BitBlt from screen (GDI, standard) ---")
hdc = u32.GetDC(None)
hdc_mem = gdi.CreateCompatibleDC(hdc)
bmp = gdi.CreateCompatibleBitmap(hdc, w, h)
old = gdi.SelectObject(hdc_mem, bmp)
gdi.BitBlt(hdc_mem, 0, 0, w, h, hdc, x, y, 0x00CC0020)

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                 ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                 ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                 ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                 ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                 ("biClrImportant", wintypes.DWORD)]

bmi = BITMAPINFOHEADER()
bmi.biSize = ctypes.sizeof(bmi)
bmi.biWidth = w
bmi.biHeight = -h
bmi.biPlanes = 1
bmi.biBitCount = 32
buf1 = (ctypes.c_ubyte * (w * h * 4))()
gdi.GetDIBits(hdc_mem, bmp, 0, h, buf1, ctypes.byref(bmi), 0)
gdi.SelectObject(hdc_mem, old)
gdi.DeleteObject(bmp)
gdi.DeleteDC(hdc_mem)
u32.ReleaseDC(None, hdc)
check_pixels(buf1, w, h, "BitBlt screen")

# ---------------------------------------------------------------------------
# Test 2: PrintWindow (PW_RENDERFULLCONTENT) — may partially work
# ---------------------------------------------------------------------------
print("\n--- Test 2: PrintWindow (PW_RENDERFULLCONTENT) ---")
u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
u32.PrintWindow.restype = wintypes.BOOL
hdc2 = u32.GetDC(None)
hdc_mem2 = gdi.CreateCompatibleDC(hdc2)
bmp2 = gdi.CreateCompatibleBitmap(hdc2, w, h)
old2 = gdi.SelectObject(hdc_mem2, bmp2)
ok = u32.PrintWindow(target_hwnd, hdc_mem2, 0x2)  # PW_RENDERFULLCONTENT
print("  PrintWindow returned:", ok)
buf2 = (ctypes.c_ubyte * (w * h * 4))()
gdi.GetDIBits(hdc_mem2, bmp2, 0, h, buf2, ctypes.byref(bmi), 0)
gdi.SelectObject(hdc_mem2, old2)
gdi.DeleteObject(bmp2)
gdi.DeleteDC(hdc_mem2)
u32.ReleaseDC(None, hdc2)
check_pixels(buf2, w, h, "PrintWindow")

# ---------------------------------------------------------------------------
# Test 3: DWM Thumbnail → PrintWindow on our window
# ---------------------------------------------------------------------------
print("\n--- Test 3: DWM Thumbnail + PrintWindow ---")
# Create a simple popup window (using "Static" class, no registration needed)
host = u32.CreateWindowExW(
    0x00080080,  # WS_EX_TOOLWINDOW | WS_EX_LAYERED
    "Static", "MagTest",
    0x80000000 | 0x10000000,  # WS_POPUP | WS_VISIBLE
    x, y, w, h, None, None, None, None)
if not host:
    print("  Failed to create host window (err %d)" % ctypes.get_last_error())
else:
    # Make it semi-transparent so it's not fully opaque on screen
    u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_byte, wintypes.DWORD]
    u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    u32.SetLayeredWindowAttributes(host, 0, 1, 0x02)  # LWA_ALPHA, nearly invisible

    # Register DWM thumbnail
    class DWM_THUMBNAIL_PROPERTIES(ctypes.Structure):
        _fields_ = [("dwFlags", wintypes.DWORD), ("rcDestination", wintypes.RECT),
                     ("rcSource", wintypes.RECT), ("opacity", ctypes.c_byte),
                     ("fVisible", wintypes.BOOL), ("fSourceClientAreaOnly", wintypes.BOOL)]

    thumb = ctypes.c_void_p()
    dwm.DwmRegisterThumbnail.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p)]
    dwm.DwmRegisterThumbnail.restype = ctypes.c_long
    hr = dwm.DwmRegisterThumbnail(host, target_hwnd, ctypes.byref(thumb))
    if hr != 0:
        print("  DwmRegisterThumbnail failed: 0x%08X" % (hr & 0xFFFFFFFF))
    else:
        props = DWM_THUMBNAIL_PROPERTIES()
        props.dwFlags = 0x1F  # DWM_TNP_RECTDESTINATION | VISIBLE | OPACITY | SOURCECLIENTAREAONLY | RECTSOURCE
        props.rcDestination = wintypes.RECT(0, 0, w, h)
        props.rcSource = wintypes.RECT(0, 0, w, h)
        props.opacity = 255
        props.fVisible = True
        props.fSourceClientAreaOnly = False
        dwm.DwmUpdateThumbnailProperties.argtypes = [ctypes.c_void_p, ctypes.POINTER(DWM_THUMBNAIL_PROPERTIES)]
        dwm.DwmUpdateThumbnailProperties.restype = ctypes.c_long
        hr2 = dwm.DwmUpdateThumbnailProperties(thumb, ctypes.byref(props))
        print("  DwmUpdateThumbnailProperties: 0x%08X" % (hr2 & 0xFFFFFFFF))

        # Let DWM render
        time.sleep(0.2)

        # Capture our host window via PrintWindow
        hdc3 = u32.GetDC(None)
        hdc_mem3 = gdi.CreateCompatibleDC(hdc3)
        bmp3 = gdi.CreateCompatibleBitmap(hdc3, w, h)
        old3 = gdi.SelectObject(hdc_mem3, bmp3)
        ok = u32.PrintWindow(host, hdc_mem3, 0x2)
        print("  PrintWindow(host) returned:", ok)
        buf3a = (ctypes.c_ubyte * (w * h * 4))()
        gdi.GetDIBits(hdc_mem3, bmp3, 0, h, buf3a, ctypes.byref(bmi), 0)
        check_pixels(buf3a, w, h, "DWM thumb → PrintWindow")

        # Also try BitBlt from screen at the host window's position
        gdi.BitBlt(hdc_mem3, 0, 0, w, h, hdc3, x, y, 0x00CC0020)
        buf3b = (ctypes.c_ubyte * (w * h * 4))()
        gdi.GetDIBits(hdc_mem3, bmp3, 0, h, buf3b, ctypes.byref(bmi), 0)
        check_pixels(buf3b, w, h, "DWM thumb → BitBlt screen")

        gdi.SelectObject(hdc_mem3, old3)
        gdi.DeleteObject(bmp3)
        gdi.DeleteDC(hdc_mem3)
        u32.ReleaseDC(None, hdc3)

        dwm.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
        dwm.DwmUnregisterThumbnail(thumb)

    u32.DestroyWindow(host)

# ---------------------------------------------------------------------------
# Test 4: Magnification API
# ---------------------------------------------------------------------------
print("\n--- Test 4: Magnification API ---")
try:
    mag = ctypes.WinDLL("magnification")
except OSError:
    print("  magnification.dll not found")
    mag = None

if mag:
    mag.MagInitialize.restype = wintypes.BOOL
    if not mag.MagInitialize():
        print("  MagInitialize failed (err %d)" % ctypes.get_last_error())
    else:
        print("  MagInitialize OK")

        # Check if MagSetImageScalingCallback exists
        has_callback = hasattr(mag, "MagSetImageScalingCallback")
        print("  MagSetImageScalingCallback available:", has_callback)

        # Create host window
        mag_host = u32.CreateWindowExW(
            0x00080088,  # WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT
            "Static", "MagHost",
            0x80000000 | 0x10000000,  # WS_POPUP | WS_VISIBLE
            0, 0, w, h, None, None, None, None)
        u32.SetLayeredWindowAttributes(mag_host, 0, 1, 0x02)

        # Create Magnifier child
        mag_child = u32.CreateWindowExW(
            0, "Magnifier", "MagChild",
            0x40000000 | 0x10000000,  # WS_CHILD | WS_VISIBLE
            0, 0, w, h, mag_host, None, None, None)

        if not mag_child:
            print("  Failed to create Magnifier window (err %d)" % ctypes.get_last_error())
        else:
            print("  Magnifier window created: hwnd=%d" % mag_child)

            # Set source to the target region
            source = wintypes.RECT(x, y, x + w, y + h)
            mag.MagSetWindowSource.argtypes = [wintypes.HWND, wintypes.RECT]
            mag.MagSetWindowSource.restype = wintypes.BOOL
            ok = mag.MagSetWindowSource(mag_child, source)
            print("  MagSetWindowSource:", ok)

            # Set callback if available
            captured_data = [None]
            captured_size = [0, 0]

            if has_callback:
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
                def mag_callback(hwnd, srcdata, srcheader, destdata, destheader,
                                  unclipped, clipped, dirty):
                    sw, sh = srcheader.width, srcheader.height
                    stride = srcheader.stride
                    if sw > 0 and sh > 0 and srcdata:
                        nbytes = stride * sh
                        buf = (ctypes.c_ubyte * nbytes)()
                        ctypes.memmove(buf, srcdata, nbytes)
                        captured_data[0] = buf
                        captured_size[0] = sw
                        captured_size[1] = sh
                        print("  Callback fired: %dx%d stride=%d" % (sw, sh, stride))
                    return True

                mag.MagSetImageScalingCallback.argtypes = [wintypes.HWND, ctypes.c_void_p]
                mag.MagSetImageScalingCallback.restype = wintypes.BOOL
                ok = mag.MagSetImageScalingCallback(mag_child, mag_callback)
                print("  MagSetImageScalingCallback:", ok)

            # Force repaint
            u32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
            u32.InvalidateRect(mag_child, None, True)
            u32.UpdateWindow.argtypes = [wintypes.HWND]
            u32.UpdateWindow(mag_child)

            # Pump messages
            class MSG(ctypes.Structure):
                _fields_ = [("hwnd", wintypes.HWND), ("message", ctypes.c_uint),
                             ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                             ("time", wintypes.DWORD), ("pt", wintypes.POINT)]
            msg = MSG()
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    u32.TranslateMessage(ctypes.byref(msg))
                    u32.DispatchMessageW(ctypes.byref(msg))
                time.sleep(0.01)

            if captured_data[0]:
                cw, ch = captured_size
                check_pixels(captured_data[0], cw, ch, "Mag callback")
            else:
                print("  Callback did NOT fire — trying PrintWindow on Magnifier window")
                hdc4 = u32.GetDC(None)
                hdc_mem4 = gdi.CreateCompatibleDC(hdc4)
                bmp4 = gdi.CreateCompatibleBitmap(hdc4, w, h)
                old4 = gdi.SelectObject(hdc_mem4, bmp4)
                ok = u32.PrintWindow(mag_child, hdc_mem4, 0x2)
                print("  PrintWindow(mag_child) returned:", ok)
                buf4 = (ctypes.c_ubyte * (w * h * 4))()
                gdi.GetDIBits(hdc_mem4, bmp4, 0, h, buf4, ctypes.byref(bmi), 0)
                check_pixels(buf4, w, h, "Mag → PrintWindow")

                # Also try BitBlt from screen at Magnifier position
                gdi.BitBlt(hdc_mem4, 0, 0, w, h, hdc4, 0, 0, 0x00CC0020)
                buf4b = (ctypes.c_ubyte * (w * h * 4))()
                gdi.GetDIBits(hdc_mem4, bmp4, 0, h, buf4b, ctypes.byref(bmi), 0)
                check_pixels(buf4b, w, h, "Mag → BitBlt screen")

                gdi.SelectObject(hdc_mem4, old4)
                gdi.DeleteObject(bmp4)
                gdi.DeleteDC(hdc_mem4)
                u32.ReleaseDC(None, hdc4)

            u32.DestroyWindow(mag_child)
        u32.DestroyWindow(mag_host)
        mag.MagUninitialize()

# ---------------------------------------------------------------------------
# Test 5: BitBlt from WINDOW DC (not screen DC) — reads window's own DC
# ---------------------------------------------------------------------------
print("\n--- Test 5: BitBlt from window DC (GetDC(hwnd)) ---")
hdc5 = u32.GetDC(target_hwnd)
if not hdc5:
    print("  GetDC(target) failed")
else:
    hdc_mem5 = gdi.CreateCompatibleDC(hdc5)
    bmp5 = gdi.CreateCompatibleBitmap(hdc5, w, h)
    old5 = gdi.SelectObject(hdc_mem5, bmp5)
    gdi.BitBlt(hdc_mem5, 0, 0, w, h, hdc5, 0, 0, 0x00CC0020)
    buf5 = (ctypes.c_ubyte * (w * h * 4))()
    bmi5 = BITMAPINFOHEADER()
    bmi5.biSize = ctypes.sizeof(bmi5)
    bmi5.biWidth = w
    bmi5.biHeight = -h
    bmi5.biPlanes = 1
    bmi5.biBitCount = 32
    gdi.GetDIBits(hdc_mem5, bmp5, 0, h, buf5, ctypes.byref(bmi5), 0)
    gdi.SelectObject(hdc_mem5, old5)
    gdi.DeleteObject(bmp5)
    gdi.DeleteDC(hdc_mem5)
    u32.ReleaseDC(target_hwnd, hdc5)
    check_pixels(buf5, w, h, "Window DC BitBlt")

print("\n=== SUMMARY ===")
print("If any test above says 'HAS CONTENT', that method can capture")
print("WDA-protected windows without removing WDA.")
print("Look for 'DWM thumb → BitBlt screen' or 'Mag callback' as the best options.")
